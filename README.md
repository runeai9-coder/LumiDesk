# Water Flow 🍁

A native **Windows 10/11** AI desktop agent. The AI inside is named **Ember**.

Water Flow runs local `.gguf` models **in-process** on your GPU — no Ollama, no LM
Studio, no cloud API calls. Inference is handled by an embedded `llama-cpp-python`
runtime so everything stays on your machine.

- Target machine: Lenovo LOQ · Ryzen 7 · **RTX 3050 (6 GB VRAM)** · 16 GB RAM
- One large model in VRAM at a time (model manager swaps Orchestrator ⟷ Coder ⟷ Backup)
- Frameless, transparent, always-on-top circular overlay (amber/leaf 🍁 accent)
- Global hotkey `Ctrl+PageUp` toggles the Ember command input
- Drag-and-drop `.gguf` files onto the overlay to install models

---

## Repository tree

```
WaterFlow/
├── README.md
├── ARCHITECTURE.md
├── requirements.txt
├── .gitignore
├── config.json
├── main.py                      # entry point: tray + overlay bootstrap
├── core/
│   ├── __init__.py
│   ├── model_manager.py        # scan, fuzzy detect, load/unload/switch, VRAM cleanup, OOM fallback
│   ├── router.py               # routing: orchestrator / coder / backup
│   ├── agent_loop.py           # observe -> plan -> act (max 15 steps)
│   └── tools.py                # Windows actions, files, notes, Blender runner
├── ui/
│   ├── __init__.py
│   └── overlay.py              # circular overlay, command bubble, sticky notes, models panel, drag-drop
└── models/                     # *.gguf live here (gitignored, never committed)
    └── .gitkeep
```

---

## 1. Install llama-cpp-python with CUDA (RTX 3050)

The RTX 3050 uses CUDA 12.x. You **must** install a CUDA-enabled wheel, otherwise
inference silently falls back to slow CPU.

### Option A — prebuilt CUDA wheel (recommended, fastest)

```powershell
# In a PowerShell terminal, inside your venv:
python -m venv .venv
.venv\Scripts\Activate.ps1

# Check your CUDA version:
nvidia-smi   # look at the "CUDA Version:" line (e.g. 12.4)

# Install the matching prebuilt wheel from jllllll's index:
pip install llama-cpp-python==0.2.90+cu124 --extra-index-url https://jllllll.github.io/llama-cpp-python-cu124-whl
```

If your CUDA version differs (e.g. 12.2 / 12.6), change `cu124` accordingly
(`cu122`, `cu126`). The wheels are built with `n_gpu_layers` support enabled.

### Option B — build from source with CUDA (no prebuilt available)

Requires **Visual Studio Build Tools 2022** (with "Desktop development with C++")
and the **NVIDIA CUDA Toolkit** installed.

```powershell
pip uninstall llama-cpp-python -y
$env:CMAKE_ARGS = "-DGGML_CUDA=ON"
pip install llama-cpp-python==0.2.90 --upgrade --force-reinstall --no-cache-dir
```

Verify GPU offload works after install:

```python
from llama_cpp import Llama
print(Llama(model_path="models/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
            n_gpu_layers=-1, n_ctx=4096, verbose=True))
# Look for "ggml_cuda" / "CUDA" lines in the startup log.
```

---

## 2. Install the rest

```powershell
pip install -r requirements.txt
```

> PySide6 is large (~100 MB). On first launch it may take a moment.

---

## 3. Place your model files

Download GGUF models (Q4_K_M recommended for 6 GB) and drop them into `./models/`.
Exact filenames are **not required** — Water Flow fuzzy-detects roles from the name:

| Role          | Fuzzy match (case-insensitive)                | Example file |
|---------------|------------------------------------------------|--------------|
| Orchestrator  | contains `qwen` and **not** `coder`            | `Qwen2.5-7B-Instruct-Q4_K_M.gguf` |
| Coder         | contains `coder`                               | `Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf` |
| Backup        | contains `phi` or `mini` or `backup`           | `Phi-3.5-mini-instruct-Q4_K_M.gguf` |

- Files like `Qwen2.5-7B-Instruct-Q4_K_M (1).gguf` are treated as duplicates and
  ignored gracefully (a warning shows in the Models panel — the app never crashes).
- If a slot is mis-detected, open the **Models** panel and use the dropdown to
  reassign. The manual assignment is saved to `config.json`.

---

## 4. Run

```powershell
python main.py
```

On startup Water Flow:
1. Auto-scans `./models/` for `*.gguf`.
2. Loads the **Orchestrator** if present (status: `ORCHESTRATOR_ACTIVE`).
3. If no model is found, it stays usable in **UI-only mode** with a clear warning.

---

## 5. Controls

| Action | Result |
|--------|--------|
| `Ctrl+PageUp` | Toggle Ember command input bubble |
| Click the circle | Open text command popup |
| `Esc` (once) | Cancel current action / close bubble |
| `Esc` (twice) | Immediately stop active task and hide overlay |
| Drag `.gguf` onto overlay | Opens/updates Models panel, copies file + assigns role |
| Models panel → Rescan | Re-detect files dropped directly into `./models/` |

---

## 6. Drag-and-drop model install

1. Drag one or more `.gguf` files onto the circular overlay **or** the Models panel.
2. Water Flow copies them into `./models/` (never overwrites an existing file;
   if a duplicate is detected it keeps one and shows status).
3. Roles are auto-assigned; you can override via the dropdown.
4. You can also drag files straight into the `./models/` folder and click **Rescan**.

---

## 7. Agent capabilities (v0.1 MVP)

**Observe** (local only, never uploaded):
- Screenshot capture (`mss` / `Pillow`)
- Active window title (`pygetwindow` / `ctypes`)

**Compact tool set:**
`open_app`, `open_url`, `type_text`, `press_key`, `click`,
`run_shell` (confirmation gate), `write_file`, `read_file`,
`create_note`, `blender_run_script`.

**Blender skill:** when asked to act in Blender, Ember prefers writing a `bpy`
Python script and running `blender --background --python temp.py` rather than
blind pixel clicks.

**Safety gate:** destructive/risky actions (delete, format, send message, purchase,
close unsaved) prompt for confirmation before executing.

**Loop guard:** observe → plan → act, capped at 15 steps to prevent runaway loops.

---

## 8. Configuration (`config.json`)

Key fields you may edit:

- `inference.n_ctx` — context size (default `4096`, max `8192`).
- `inference.n_gpu_layers` — `-1` = offload all layers to GPU. On VRAM OOM the
  model manager auto-retries with the `fallback_gpu_layers` values (`24`, then `16`).
- `routing.coder_idle_timeout_sec` — after a coding task, Coder unloads and
  Orchestrator reloads after this many seconds (default `90`).
- `hotkey.toggle_command` — global hotkey (default `ctrl+pageup`).
- `slots.*.path` — manual model path overrides (persisted on reassignment).

---

## 9. Safety / privacy

- **No cloud calls** for inference. Models load locally in-process.
- Screenshots and window titles stay on the machine; nothing is uploaded.
- `.gguf` files are gitignored and never committed to GitHub.

---

## 10. Platform notes

- Windows 10/11 only (uses `pywin32`, `ctypes`, global hotkeys).
- Python 3.10 / 3.11 recommended. Avoid 3.12 until `llama-cpp-python` CUDA wheels
  are confirmed for it on your setup.
- Keep only **one** 7B model active at a time — the manager enforces single-model
  VRAM occupancy.

---

## 11. Run checklist

```powershell
# 1. Python 3.11, 64-bit (Windows 10/11)
python --version            # expect 3.11.x

# 2. Virtualenv + activate
python -m venv .venv
.venv\Scripts\Activate.ps1

# 3. CUDA build of llama-cpp-python (RTX 3050 → cu124 wheel, see §1)
pip install llama-cpp-python==0.2.90+cu124 --extra-index-url https://jllllll.github.io/llama-cpp-python-cu124-whl

# 4. Everything else
pip install -r requirements.txt

# 5. Drop model(s) into ./models/  (or drag .gguf onto the overlay after launch)
#    Qwen2.5-7B-Instruct-Q4_K_M.gguf          -> Orchestrator
#    Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf    -> Coder      (optional)
#    Phi-3.5-mini-instruct-Q4_K_M.gguf        -> Backup     (optional)

# 6. Launch
python main.py
```

First-launch checks:

- [ ] Amber 🍁 circle appears top-center, always on top.
- [ ] Console shows the Orchestrator loading ("CUDA" / `ggml_cuda` lines in the
      llama-cpp log), then state `ORCHESTRATOR_ACTIVE`.
- [ ] `Ctrl+PageUp` opens the command bubble; `Esc` closes it.
- [ ] Type `open notepad` → bubble replies and Notepad opens.
- [ ] Type `write a note: test from Ember` → a sticky note window appears.
- [ ] Tray icon present (right-click → Models… / Rescan / Quit).
- [ ] Right-click the circle → menu works (Models… / Rescan / Stop / Quit).
- [ ] Drag a `.gguf` onto the circle → Models panel opens showing the slot.

---

## 12. Common errors + fixes

| Symptom | Cause / fix |
|---|---|
| `ModuleNotFoundError: llama_cpp` | CUDA wheel not installed (or wrong venv). Re-run §1 Option A inside the activated `.venv`, then `pip install -r requirements.txt`. |
| Inference is very slow / "CPU only" | Plain CPU wheel installed. Uninstall and reinstall the `+cu124` build (§1). Confirm with `nvidia-smi` that CUDA 12.x is present. |
| `CUDA out of memory` on load | Expected fallback: loader retries with 24 then 16 GPU layers and reports `partial` offload in the overlay tooltip. If it still fails, close other GPU apps (browser/games), use a Q4_K_M quant, and/or set `inference.n_gpu_layers` to `20` in `config.json`. |
| Overlay never appears | Check Windows display scaling / multi-monitor: circle is top-center of the primary screen. Also check the console for tracebacks — tray icon still works (click it to toggle). `Esc`×2 hides the overlay; `Ctrl+PageUp` or tray click brings it back. |
| `Ctrl+PageUp` does nothing | Another app/tool grabbed the combo, or the app isn't running. Use tray/circle click. Run from an elevated terminal only if your target apps are elevated (Windows blocks low-level hooks into higher-integrity windows). |
| Python 3.12+ install fails for `llama-cpp-python` | Use Python **3.11** (wheels are best tested there). Recreate the venv with 3.11. |
| Model slot shows "empty" | Filename didn't fuzzy-match and wasn't assigned. Open Models…, pick the file in that slot's dropdown (saved to `config.json`), or rename the file to include `qwen` / `coder` / `phi`. Then Rescan. |
| `write note ...` doesn't show a sticky | The note goes to the UI when the bubble is connected; otherwise it is appended to `notes/notes.txt`. Check that notes folder if the window didn't appear. |
| `blender_run_script` says executable not found | Install Blender or add `blender.exe` to PATH, or set `ToolBox(blender_path=...)` in `main.py`. Common install paths are auto-detected. |
| Two copies of a model (`name (1).gguf`) | Handled automatically: one copy is kept, the duplicate is listed as ignored in the Models panel. Safe to delete the `(1)` file yourself. |
| Antivirus flags the global hook / `pyautogui` | Low-level keyboard hooks and synthetic input legitimately look suspicious. Allow-list your venv/python in the AV if needed; Ember never sends keystrokes anywhere except your foreground apps. |
