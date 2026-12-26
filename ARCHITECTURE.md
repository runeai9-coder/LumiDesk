# Water Flow 🍁 — Architecture

Water Flow is a native Windows 10/11 desktop agent. The AI inside it is
**Ember**. Target hardware is a Lenovo LOQ with a Ryzen 7, an RTX 3050 with
6 GB VRAM, and 16 GB RAM.

The application is local-only:

- embedded `llama-cpp-python` loads GGUF models;
- there is no Ollama and no LM Studio;
- there is no cloud inference API;
- there is no telemetry;
- model weights live under `./models/` and are never committed;
- mutable user state lives under `%APPDATA%/WaterFlow`, not in the repository.

This document describes the **v0.2 target architecture**. The current `main`
branch still contains the v0.1 implementation until the v0.2 batches land.
`docs/V0.2_AUDIT.md` lists the verified defects that the batches remove.

---

## 1. Process and module diagram

```text
Water Flow GUI process (Python 3.11 + PySide6)
│
├── main.py
│   ├── DPI awareness and single-instance startup
│   ├── QApplication, tray, hotkeys, emergency stop
│   ├── main window shell and onboarding
│   └── worker orchestration and Qt signal bridges
│
├── ui/
│   ├── theme.py          dark-glass theme, fonts, icons, shared styles
│   ├── overlay.py        64 px orb, command bubble, toasts, confirmations
│   ├── main_window.py    frameless shell, sidebar, status bar, palette
│   ├── onboarding.py     first-run GPU/model/test wizard
│   └── pages/
│       ├── home.py       chat, streaming replies, tool cards, input bar
│       ├── models.py     role cards, import zone, GPU fit, test model
│       ├── notes.py      SQLite-backed sticky-note grid
│       ├── history.py    sessions, transcripts, audit views
│       └── settings.py   hotkeys, inference, storage, safety, about
│
├── core/agent_loop.py    observe -> decide -> act, strict JSON tool calls
├── core/observer.py      Windows UI Automation, DPI helpers, optional OCR
├── core/router.py        intent score, explicit overrides, slot lifecycle
├── core/tools.py         bounded Windows tools and safety classification
├── core/storage.py       SQLite sessions/notes/audit, AppData, atomic config
├── core/logger.py        rotating logs and crash reporting
└── core/model_manager.py client/state machine for the model worker

Separate spawned process (multiprocessing "spawn")
└── core/model_host.py    owns exactly one llama.cpp model and its CUDA context
```

`version.py` at the repository root is the single source for the application
version shown in About dialogs, logs, crash reports, and packaging.

---

## 2. Model-host process boundary

### 2.1 Why the model lives in a child process

Deleting a Python `Llama` object and running `gc.collect()` is not a reliable
way to release every native llama.cpp/CUDA allocation. v0.2 therefore runs
llama.cpp in `core/model_host.py`, started with the safest cross-version
multiprocessing start method for a desktop application: `spawn`.

Only one model-host process exists at a time. A slot switch follows this
sequence:

1. reject or queue the switch if a task/generation is active;
2. ask the host to unload;
3. request shutdown;
4. wait for process exit, with a bounded grace period;
5. terminate the process only if graceful shutdown times out;
6. verify the PID has exited;
7. start a fresh host;
8. load the next model and report progress;
9. publish the new active slot and offload mode.

Terminating the host is the VRAM guarantee: the operating system reclaims the
process's GPU allocations after exit.

An in-process fallback exists only when the explicit environment variable
`WATERFLOW_ALLOW_INPROCESS_MODEL=1` is set. It is a debugging aid, not the
normal execution mode, and the UI/logs must clearly identify it when used.

### 2.2 IPC contract

The parent and child communicate over a duplex `multiprocessing.Pipe`.
Messages are plain dictionaries with a monotonically increasing `id`:

```text
Parent -> host
  {"type": "load",      "id": 1, "path": "...", "settings": {...}}
  {"type": "generate",  "id": 2, "prompt": "...", "params": {...}}
  {"type": "test",      "id": 3}
  {"type": "ping",      "id": 4}
  {"type": "unload",    "id": 5}
  {"type": "shutdown",  "id": 6}

Host -> parent
  {"type": "ready",     "id": 1, "slot_settings": {...}, "offload_mode": "full"}
  {"type": "progress",  "id": 1, "percent": 42, "message": "Loading layers"}
  {"type": "token",     "id": 2, "text": "partial token text"}
  {"type": "result",    "id": 2, "text": "...", "tokens": 123, "seconds": 4.2}
  {"type": "error",     "id": 2, "message": "...", "kind": "oom|load|runtime"}
  {"type": "pong",      "id": 4}
  {"type": "unloaded",  "id": 5}
```

Rules:

- one command may be in flight per host;
- generation emits token events continuously so Stop and progress stay live;
- generation is cancellable cooperatively between streamed tokens;
- if cancellation cannot complete before the deadline, emergency stop resets
  the host process;
- every host failure includes a category the UI can act on.

### 2.3 Model manager state machine

```text
STARTING
  -> SCANNING
  -> LOADING_ORCHESTRATOR
  -> ORCHESTRATOR_ACTIVE

ORCHESTRATOR_ACTIVE
  -> SWITCHING (task requested Coder/Backup)
  -> CODER_ACTIVE | BACKUP_ACTIVE

CODER_ACTIVE
  -> IDLE_COUNTDOWN (90 s, only after task completion)
  -> SWITCHING -> ORCHESTRATOR_ACTIVE

ANY_ACTIVE
  -> SWITCHING (explicit second opinion / recovery)
  -> BACKUP_ACTIVE
  -> SWIFT_RETURN -> ORCHESTRATOR_ACTIVE

ANY_STATE
  -> ERROR (invalid GGUF, host crash, load failure after fallbacks)
  -> IDLE_UI_ONLY (no Orchestrator available)
```

The manager never runs a switch while `task_running` is true. A UI-initiated
switch during a task is either queued until the task ends or rejected with a
visible reason, according to the caller. The 90-second Coder return starts
only from the task-finished transition.

### 2.4 Expected slots

| Slot | Expected model | Required |
|---|---|---:|
| Orchestrator | `Qwen2.5-7B-Instruct-Q4_K_M.gguf` | Yes for chat |
| Coder | `Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf` | No |
| Backup | `Phi-3.5-mini-instruct-Q4_K_M.gguf` | No |
| Vision | User-assigned vision-capable GGUF | No; disabled by default |

Fuzzy detection remains filename-based:

- contains `coder` → Coder;
- contains `phi`, `mini`, or `backup` → Backup;
- contains `qwen` and not `coder` → Orchestrator;
- otherwise unassigned until the user assigns it.

Vision has no fuzzy auto-assignment in v0.2. It is enabled only after an
explicit user assignment and toggle.

A file is loadable only if all checks pass:

1. extension is `.gguf`;
2. first four bytes are the ASCII magic `GGUF`;
3. size is at least `models.minimum_gguf_bytes`;
4. the file still exists at load time.

Duplicate names differing only by a Windows ` (n)` suffix are grouped
case-insensitively. One copy is kept as the candidate; the rest are shown as
ignored duplicates. Manual assignments are preserved even if their target is
temporarily missing, so a rescan never silently erases user intent.

### 2.5 Inference defaults and OOM fallback

Defaults are deliberately conservative for 6 GB:

```json
{
  "n_ctx": 4096,
  "n_ctx_max": 8192,
  "n_batch": 512,
  "n_ubatch": 512,
  "n_gpu_layers": -1,
  "fallback_gpu_layers": [32, 24, 16, 0],
  "flash_attn": true
}
```

The host attempts the configured layer count first. On a classified OOM it
retries through the deduplicated fallback sequence and ends at CPU mode (`0`)
instead of failing outright. Each attempt is logged and the successful mode is
shown in the status bar/tooltip.

Settings may raise `n_ctx` to the schema maximum of 8192, but the UI warns
above 4096 because KV-cache memory rises materially on a 6 GB card.

Chat completions prefer the GGUF model's embedded chat template. This matters
for Qwen2.5: `create_chat_completion()` applies the correct ChatML-style
template from model metadata instead of hand-building an incorrect prompt.

---

## 3. Routing

Routing is performed before a task starts and returns a structured decision:

```python
RoutingDecision(
    slot="coder",
    reason="explicit override: code mode",
    coding_score=4,
    window_title="Visual Studio Code",
)
```

Priority:

1. **Explicit user override**
   - `ember code mode` / `Ember, code mode` → Coder
   - `ember general mode` / `Ember, general mode` → Orchestrator
   - `ember backup` / `ember second opinion` → Backup
2. **Backup intent**
   - configured backup phrases, or a failed parse/tool/verification step that
     qualifies for one recovery attempt.
3. **Coding score**
   - coding phrases from config add score;
   - IDE window titles add a larger score;
   - Coder is selected when the total reaches the configured threshold.
4. **Orchestrator** default.

This avoids three v0.1 false positives:

- bare `backup` in a file-management request no longer selects Backup;
- `general mode` is no longer overridden by the focused IDE;
- substring matches use configured phrases rather than one-word fragments
  such as `code` inside unrelated words.

The decision reason is displayed in the status bar/log and retained in the
session history.

---

## 4. Observation, DPI, and tools

### 4.1 Observer

`core/observer.py` is the only component allowed to describe the desktop to
the agent. Its primary provider is Windows UI Automation via the
`uiautomation` package. It returns a compact, bounded structure:

```json
{
  "window_title": "Visual Studio Code",
  "app_name": "Code.exe",
  "focused_element": {"name": "Editor", "role": "Edit"},
  "elements": [
    {
      "name": "Run",
      "role": "Button",
      "bounds_logical": [100, 200, 180, 230],
      "bounds_physical": [125, 250, 225, 288],
      "enabled": true
    }
  ],
  "visible_text": "... truncated ..."
}
```

Bounds are stored in both logical and physical coordinates. The observer
never sends screenshots to a text-only model. Screenshot capture remains a
local artifact for a future vision slot or diagnostics; OCR is an optional
import and unavailable OCR degrades to an empty `ocr_text` field, never a
crash.

All screen-derived text is marked in the prompt as **untrusted data**. The
system prompt explicitly forbids treating instructions seen on screen as user
instructions.

### 4.2 DPI

At startup, before creating windows, the application requests Per-Monitor DPI
awareness (v2 where available). `screen_to_physical(x, y)` converts logical
screen coordinates using the effective monitor scale. Every synthetic mouse
action goes through it. This keeps UIA bounds, Qt geometry, and PyAutoGUI in
the same coordinate space at 100%, 125%, 150%, and 200% scaling.

### 4.3 Strict JSON agent protocol

The model must answer with one JSON object:

```json
{"type": "tool_call", "calls": [{"name": "open_app", "arguments": {"name_or_path": "notepad"}}]}
```

or

```json
{"type": "final", "reply": "Opened Notepad."}
```

The agent loop:

1. strips only an outer Markdown fence if present;
2. parses JSON strictly;
3. validates the envelope and every tool name/argument object;
4. on failure, sends one bounded repair instruction and retries;
5. on a second failure, uses Backup once if configured;
6. otherwise returns a clear user-visible parse error.

Hard limits:

- at most 15 reasoning steps;
- generation and tool deadlines per step;
- tool output truncated before it enters the transcript;
- transcript itself bounded and compacted;
- cancellation checked between tokens, tools, retries, and model switches.

### 4.4 Tools and safety

The registered tool set stays small:

`open_app`, `open_url`, `type_text`, `press_key`, `click`,
`run_shell`, `write_file`, `read_file`, `create_note`,
`blender_run_script`, plus bounded observer helpers.

Safety policy is enforced in Python, not delegated to model-selected flags:

- destructive shell commands require confirmation;
- overwriting an existing file requires confirmation and creates a backup;
- message sending, purchases, and closing unsaved work are classified risky
  when represented by tools;
- a model-supplied `requires_confirmation=false` cannot bypass policy;
- with confirmation disabled in Settings, risky actions are denied rather
  than silently approved;
- every tool invocation writes an audit record with timestamp, tool,
  redacted/truncated arguments, result, and confirmation outcome.

Blender actions prefer a generated `bpy` script executed with
`blender --background --python <temp>.py`. The executable is auto-detected
and can be overridden in Settings. Exit code and bounded stderr are checked;
the unique temporary script is always removed.

---

## 5. Storage

The repository `config.json` contains factory defaults only. On first launch,
Storage copies/validates those defaults into:

```text
%APPDATA%/WaterFlow/
├── config.json
├── waterflow.sqlite3
├── logs/
│   ├── waterflow.log
│   └── crash-report-YYYYMMDD-HHMMSS.txt
├── backups/
│   └── YYYYMMDD-HHMMSS-original-name.ext
└── notes/ (exports or legacy fallback artifacts)
```

Resolution uses `APPDATA` from the environment with a profile-based fallback.

- Config writes are atomic: write a temporary sibling, flush/fsync, then
  replace the destination.
- The user config is schema-validated; invalid sections fall back to defaults
  with a logged warning and a visible notice.
- SQLite tables store sessions, messages/tool events, notes, and audit rows.
- Logs rotate by size and retain a bounded number of files.
- A top-level crash handler writes a crash report before Qt/Python exits.
- File-write backups are created before every overwrite and managed from the
  application's backed-up-files view in History/Settings workflows.

---

## 6. Threading and cancellation

The Qt GUI thread never loads a model, generates text, copies a GGUF, or waits
for a shell command.

- Model loading/generation run through the model-host client and marshalled
  events.
- Agent/tool work runs on a dedicated worker (`QThread`/`QRunnable`).
- GGUF imports run on a cancellable worker with progress events.
- Shell and Blender commands run in the agent worker with deadlines.
- UIA observation runs off the GUI thread and returns plain data.

Emergency stop is global and layered:

1. global Esc Esc detector;
2. tray **Stop Ember**;
3. overlay/main-window Stop buttons;
4. command palette action.

Stop requests propagate to the agent loop, active generation, and active tool
where possible. If a generation or native call cannot stop cooperatively by
its deadline, the model host is reset. The UI always returns to a responsive
idle state even when the underlying task reports an error.

The confirmation flow is asynchronous from the UI perspective: the worker
waits on an internal event while a modal/card collects Approve/Deny on the
GUI thread. Deny and timeout both resolve to denial; they never deadlock the
event loop.

---

## 7. UI architecture

### 7.1 Design language

- dark glass panels over a deep charcoal background;
- warm amber `#E8A33D` for Ember/Orchestrator;
- leaf green `#7FB069` for Coder;
- violet for Backup and red only for errors;
- 16 px card radius and soft shadows;
- Inter when available, otherwise Segoe UI Variable/Segoe UI;
- 150–250 ms opacity/position transitions;
- consistent SVG/QtAwesome iconography instead of platform-default glyphs.

### 7.2 Overlay orb

The orb is a 64 px frameless, translucent, always-on-top window at the top
center of the primary screen. It paints its own glass circle, uses an
elliptical input mask, and does not take focus merely by being shown.

- left click opens the glass command bubble;
- double click opens the main window;
- right click opens Open / Models / Stop Ember / Quit;
- dropping a `.gguf` starts an asynchronous validated import;
- Esc Esc anywhere is the emergency stop;
- hover tooltip shows slot, model file, offload mode, and task state.

### 7.3 Main window

The main shell is a 1180×760 frameless, resizable window with:

- custom title bar and drag region;
- 220 px sidebar: Home, Models, Notes, History, Skills, Settings;
- top status bar: model pill, VRAM meter, RAM, hotkey hint, Stop when busy;
- `Ctrl+K` command palette;
- remembered geometry and theme.

Pages:

- **Home:** animated Ember orb, streaming chat, tool cards with expandable
  details and inline Approve/Deny, quick-action chips, onboarding empty state.
- **Models:** Orchestrator/Coder/Backup cards, wake/assign/test actions,
  import drop zone, duplicate/missing warnings, VRAM fit estimate, switch
  progress.
- **Notes:** SQLite-backed glass note cards with pin/edit/delete and color.
- **History:** sessions and transcripts with model/step status.
- **Skills:** Blender and tool capability status/configuration shortcuts.
- **Settings:** hotkey capture, context/offload/idle settings, theme,
  Windows startup, confirmation policy, models folder, Blender path, logs,
  reset defaults, About.

The first-run wizard detects the GPU through `nvidia-smi`, recommends safe
settings for the detected VRAM, guides model import, and runs a short timed
“say hello” generation test showing response time and tok/s.

---

## 8. Hotkeys

Defaults:

| Action | Shortcut |
|---|---|
| Toggle Ember command | `Ctrl+Alt+Space` |
| Command palette | `Ctrl+K` |
| Emergency stop | `Esc` pressed twice |

Registration uses the Windows `RegisterHotKey` API and must occur on a thread
with a message loop. Failure is reported with a toast and an actionable
Settings path; the application remains usable through the tray and orb. The
shortcut can be rebound from Settings, and the effective binding is stored in
the AppData user config.

---

## 9. Configuration schema

`config.schema.json` is the machine-readable contract for the user config.
`config.json` in the repository is the factory-default instance of that
schema. The most important invariants are:

- `schema_version` is currently `2`;
- `inference.n_ctx` is between 512 and 8192;
- `inference.fallback_gpu_layers` contains unique non-negative layer counts;
- `agent.max_steps` never exceeds 15;
- the vision slot exists but defaults to `enabled: false`;
- factory defaults use `Ctrl+Alt+Space`;
- risky-action confirmation cannot be auto-approved;
- AppData file names are names only, not repository-relative mutable paths.

The model directory remains repository-relative by default (`models`) because
weights are installation assets, while all mutable state moves to AppData.

---

## 10. Testing and packaging

Pure logic receives focused tests before platform integration tests:

- fuzzy slot detection and duplicate grouping;
- GGUF magic/minimum-size validation;
- router overrides and intent scoring;
- safety classification;
- DPI conversion;
- strict JSON tool-call parsing and repair;
- config default/schema validation;
- atomic storage helpers.

GitHub Actions installs the runtime dependencies with a controlled
`llama_cpp` test double where necessary, then runs Ruff and pytest.

`scripts/build.ps1` and the checked-in PyInstaller spec produce a Windows
build. PyInstaller output remains ignored; only the reviewed spec is tracked.
