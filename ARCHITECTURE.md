# Water Flow 🍁 — Architecture

Native Windows 10/11 desktop agent. The AI is **Ember**. All inference is local
and in-process: `.gguf` weights are loaded by the embedded `llama-cpp-python`
runtime. There is **no** Ollama, **no** LM Studio, **no** cloud API call.

Target: Lenovo LOQ · Ryzen 7 · RTX 3050 (6 GB VRAM) · 16 GB RAM.

---

## 1. Module diagram

```
main.py (entry point)
│
├── ui/overlay.py
│     ├── CircularOverlay   frameless transparent circle, top-center, always-on-top
│     │                     states: idle / listening / thinking / CODER / BACKUP /
│     │                     speaking / error badges; .gguf drag-drop target;
│     │                     right-click menu (Models / Rescan / Stop / Quit)
│     ├── CommandBubble     text command popup ("write note ..." → sticky note)
│     ├── StickyNote        desktop sticky-note window (create_note target)
│     └── ModelsPanel       3 slot rows (path / size / loaded|sleeping),
│                           manual-assign dropdowns, Rescan, warnings
│
├── core/router.py          decides which slot a command goes to
├── core/agent_loop.py      observe → plan → act (max 15 steps),
│                           REPLY:/CALL:/DONE protocol, 1× Backup recovery
├── core/tools.py           ToolBox — the ONLY actions Ember can take
└── core/model_manager.py   scan / fuzzy-detect / load / unload / switch,
                            single-model VRAM lifecycle, OOM fallback offload
```

Data flow for one command:

```
Ctrl+PageUp / click circle ─► CommandBubble ─► main.on_submit (worker thread)
   ─► AgentLoop.run
        ├─ Router.route(command, active window title) ─► slot
        ├─ ModelManager.load_slot(slot)   (del + gc if switching)
        ├─ observe: active window title (local only)
        └─ loop ≤15 steps:
             ModelManager.generate ─► parse REPLY/CALL/DONE
             ─► ToolBox.dispatch ─► RESULT fed back into transcript
             ─► tool failure + Backup present ─► one Backup attempt
   ─► reply shown in CommandBubble; overlay state updated via bridges
```

Threading: model loads and inference run in `Worker` (QThread) threads so the
UI never blocks. Cross-thread communication uses Qt signals (`ModelBridge`,
`ConfirmBridge`, `NoteBridge`). The safety-confirm dialog is shown on the UI
thread; the worker blocks on an event until the user answers (120 s timeout →
deny).

---

## 2. Model manager state machine

States (`core/model_manager.ModelState`):

| State | Meaning |
|---|---|
| `IDLE` | Nothing loaded (or UI-only mode: no Orchestrator found) |
| `LOADING` | A model is being loaded into VRAM |
| `ORCHESTRATOR_ACTIVE` | Orchestrator resident and ready |
| `CODER_ACTIVE` | Coder resident and ready |
| `BACKUP_ACTIVE` | Backup resident and ready |
| `SWITCHING` | Old model released (`del` + `gc.collect()`), new one loading |
| `ERROR` | Load/inference failed; `last_error` + `offload_mode` in status |

Transitions:

```
startup ──► scan() ──► Orchestrator found? ──yes──► LOADING ──► ORCHESTRATOR_ACTIVE
                       │                                    (OOM → retry 24 → 16 layers)
                       └──no──► IDLE (UI-only mode + warning)

ORCHESTRATOR_ACTIVE ──coding task──► SWITCHING ──► CODER_ACTIVE
CODER_ACTIVE ──idle 90 s / task done──► SWITCHING ──► ORCHESTRATOR_ACTIVE
<any active> ──failure / "second opinion"──► SWITCHING ──► BACKUP_ACTIVE
BACKUP_ACTIVE ──recovery done──► SWITCHING ──► ORCHESTRATOR_ACTIVE
<any> ──load error──► ERROR ──► (next load attempt) LOADING
```

**Single-model rule:** only one large model is ever resident. Every switch is
`del model` → `gc.collect()` → best-effort CUDA cache clear → load the next one.

**Safe inference defaults:** `n_ctx=4096` (max 8192), `n_gpu_layers=-1` (full
offload). On CUDA/VRAM OOM the loader retries with `fallback_gpu_layers`
(`24`, then `16`) and records the active mode (`full` / `partial` + layer
count) in `get_status()`, surfaced in the overlay tooltip and Models panel.

**Auto-scan & fuzzy roles** (`./models/*.gguf`, case-insensitive, no exact
filenames required):

| Contains | Slot |
|---|---|
| `coder` | Coder |
| `phi` / `mini` / `backup` | Backup |
| `qwen` (and not `coder`) | Orchestrator |
| anything else | unassigned → manual dropdown |

`name (1).gguf` duplicates are detected by stripping the ` (n)` suffix: one
copy is kept, the rest are listed as ignored and warned about — never a crash.
Manual overrides persist to `config.json` (`slots.<slot>.path`).

---

## 3. Routing rules (`core/router.py`)

Priority order in `decide_slot(command, window_title)`:

1. **Backup** — command contains a backup keyword (`second opinion`, `backup`,
   `try again`, `rethink`, `verify`, `double check`), or the agent loop reports
   a tool/verification failure.
2. **Coder** — command contains a coding keyword (`code`, `debug`, `python`,
   `function`, `refactor`, `bug`, …) **or** the active window title matches an
   IDE (`Visual Studio Code`, `PyCharm`, `IntelliJ`, `Blender`, …).
3. **Orchestrator** — everything else (default).

After a coding task finishes (or the Coder has been idle for
`routing.coder_idle_timeout_sec`, default **90 s**), the Coder is unloaded and
the Orchestrator is reloaded. A Backup recovery is followed by a return to the
Orchestrator. If the routed slot file is missing, routing falls back to
whatever slot is currently loaded; if nothing is loaded the agent replies
with the UI-only-mode message instead of crashing.

---

## 4. Agent loop (`core/agent_loop.py`)

- **Observe:** local only — active window title (and `capture_screenshot()`
  when a tool asks). Nothing is uploaded.
- **Protocol:** the model answers with `REPLY: …`, `CALL: <tool> <json args>`
  (several CALLs allowed), and/or `DONE`. Kept deliberately tiny so 7B models
  stay reliable; the system prompt is the protocol + one short role prompt
  from `config.json`.
- **Act:** each CALL is dispatched through `ToolBox`; results are appended to
  the transcript and fed back. Hard cap: `agent.max_steps` = **15**.
- **Recovery:** on the first tool failure, if a Backup slot exists, the loop
  switches to Backup for one corrected attempt, then returns to Orchestrator.
- **Stop:** `request_stop()` (Esc ×2 in the bubble, or overlay right-click →
  Stop) ends the loop at the next step boundary and hides the overlay.

Tools (`core/tools.py`) — the complete set:

`open_app`, `open_url`, `type_text`, `press_key`, `click`,
`run_shell(requires_confirmation=True)`, `write_file`, `read_file`,
`create_note`, `blender_run_script`, plus observe helpers
`capture_screenshot`, `get_active_window_title`, `list_windows`.

**Safety gate:** `run_shell` commands matching destructive patterns (`del`,
`format`, `shutdown`, `reg delete`, `rm -rf`, `diskpart`, …) require UI
confirmation. With no UI connected they are denied by default. Every tool
returns `{ok, output, error}` and can never crash the loop.

**Blender skill:** prefer a `bpy` script via
`blender --background --python temp.py` over blind clicks. Blender is located
via PATH or the standard `Program Files\Blender Foundation\…` install paths.

---

## 5. UI states (`ui/overlay.py`)

| Overlay | Meaning |
|---|---|
| dim amber 🍁 | idle / nothing loaded |
| amber, spinning | loading / switching / thinking |
| amber `E` | Orchestrator active |
| green `CODE` | Coder active |
| violet `BACK` | Backup active |
| red `ERR` | error (details in tooltip) |

Controls: `Ctrl+PageUp` toggles the command bubble · click circle opens it ·
`Esc` once closes the bubble · `Esc` twice stops the task and hides the
overlay (hotkey or tray click brings it back) · drag `.gguf` onto the circle
or Models panel installs it · tray menu: Toggle / Models… / Rescan / Quit.

Voice/Whisper input is a stub button in the bubble (disabled) — text is the
v0.1 input path.
