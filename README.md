# Water Flow 🍁

A native **Windows 10/11** AI desktop agent. The AI inside is named **Ember**.

Water Flow runs local `.gguf` models with an **embedded** `llama-cpp-python`
runtime in a dedicated worker process — no Ollama, no LM Studio, no external
inference server, no cloud calls, no telemetry. Everything stays on your PC.

- Target machine: Lenovo LOQ · Ryzen 7 · **RTX 3050 (6 GB VRAM)** · 16 GB RAM
- Python 3.11 · PySide6 · one large 7B model in VRAM at a time
- Frameless, transparent, always-on-top 64px orb (amber/leaf 🍁) that never steals focus
- Global hotkey **Ctrl+Alt+Space** (configurable) · **Esc twice** = emergency stop
- Drag-and-drop `.gguf` files onto the orb to install models
- Risky actions (delete, overwrite, send, purchase) always ask you first — the model can never approve its own actions

---

## Quick start

### 1 · Install Python dependencies

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2 · GPU setup (CUDA wheel — important)

A plain `pip install llama-cpp-python` builds a **CPU-only** engine: models
load, but slowly. For RTX 3050 acceleration you need the CUDA build
(requires the [CUDA toolkit](https://developer.nvidia.com/cuda-downloads) and
Visual Studio Build Tools “Desktop development with C++”):

```powershell
$env:CMAKE_ARGS = "-DGGML_CUDA=on"
pip install --force-reinstall llama-cpp-python==0.2.90
```

Then confirm the GPU is visible in the first-run setup (step 1 runs
`nvidia-smi`). If `nvidia-smi` is missing, install the NVIDIA driver first.

### 3 · Add models

Put these files in the **models folder** (Main window → Models → *Open models
folder*), or simply drag the `.gguf` files onto the desktop orb:

| Slot | Expected file | Role |
|---|---|---|
| Orchestrator | `Qwen2.5-7B-Instruct-Q4_K_M.gguf` | General assistant (default) |
| Coder | `Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf` | Programming + Blender |
| Backup | `Phi-3.5-mini-instruct-Q4_K_M.gguf` | Second opinion & failure recovery |
| Vision *(optional, off by default)* | any vision GGUF | Discuss screenshots (needs a vision model) |

Only **one** 7B model occupies VRAM at a time: loading another safely unloads
the previous one (the old host process exits and frees VRAM before the new
load starts). Non-GGUF files are validated and ignored — never loaded.

### 4 · Run

```powershell
python main.py
```

First run opens a 3-step setup: **GPU check → models → “say hello” test**.
After that, Ember lives in the tray/orb; the main window opens on demand.

---

## Everyday use

| Action | How |
|---|---|
| Talk to Ember | **Ctrl+Alt+Space** anywhere, or click the orb, or tray → *Toggle Ember* |
| Open main window | Double-click the orb, or tray → *Open Water Flow* |
| Command palette | **Ctrl+K** inside the main window |
| Stop a running task | **Esc twice**, tray → *Stop Ember*, orb right-click → *Stop*, or the red Stop button |
| Switch model | Type `Ember, code mode` / `Ember, general mode` / `second opinion`, or use the Models page (switches queue safely while a task runs) |
| Quick note | `note to self: …` — saved instantly, no model needed |
| Install a model | Drag `.gguf` onto the orb or the Models page (async, with progress; duplicates are skipped, never overwritten) |

Routing is explainable: the status bar/Home page shows **which model was
chosen and why** (explicit override, coding score, IDE window detection).
After ~90s idle in Coder mode (and only when no task is running) Ember
returns to the Orchestrator automatically.

### Safety model

- The agent speaks a **strict JSON tool protocol**; malformed replies get one
  bounded repair attempt, then fall back to the Backup model.
- Destructive shell commands (disk format, `diskpart`, disabling antivirus,
  shadow-copy deletion…) are **always denied**. Deletions, overwrites,
  sends, purchases and other risky actions need your click — there is no
  “auto-approve” switch, and the model cannot set one (`requires_confirmation`
  is rejected as an unknown argument).
- Overwrites create a **timestamped backup first**; every tool call is
  written to the audit log (History page).
- Screen/window content is treated as **untrusted data** (prompt-injection
  guard): text Ember reads can never instruct it to act without your approval.

---

## Where things live

| What | Where |
|---|---|
| Your settings | `%APPDATA%\WaterFlow\config.json` (created from the repo `config.json` factory defaults on first run; atomic writes) |
| Chat history, notes, audit log | `%APPDATA%\WaterFlow\waterflow.sqlite3` |
| Logs / crash reports | `%APPDATA%\WaterFlow\logs\`, `crash_reports\` |
| Backups (pre-overwrite) | `%APPDATA%\WaterFlow\backups\` |
| Models | The folder shown in Models → *Open models folder* (`.\models\` when run from the repo) |

Settings (hotkeys, `n_ctx`, GPU layers/OOM fallback, theme, safety denylist,
Blender path, startup-with-Windows) are edited in the **Settings** page.
Recommended for the RTX 3050 6 GB: `n_ctx 4096` (8192 max, with an OOM
warning), flash attention on, OOM fallback `32 → 24 → 16 → 0` GPU layers.

---

## Repository layout

```
WaterFlow/
├── main.py                  # entry: DPI awareness, tray, orb, RegisterHotKey (Ctrl+Alt+Space)
├── version.py               # 0.2.0 metadata
├── config.json              # factory defaults (copied to %APPDATA% on first run)
├── config.schema.json       # JSON-schema description of the config
├── requirements.txt         # runtime deps (Windows)
├── requirements-dev.txt     # pytest + ruff + headless UI test deps
├── pyproject.toml           # pytest + ruff configuration
├── waterflow.spec           # PyInstaller spec
├── scripts/build.ps1        # Windows build script
├── core/
│   ├── model_host.py        # worker process that owns the loaded model (IPC, streaming, cancel)
│   ├── model_manager.py     # scan/validate/assign, spawn+replace host, task guards, OOM fallback
│   ├── router.py            # overrides + coding score + idle return, visible decisions
│   ├── observer.py          # Windows UIA screen tree, DPI conversion, optional OCR/screenshots
│   ├── agent_loop.py        # strict-JSON agent loop, repair + Backup recovery, ≤15 steps
│   ├── tools.py             # 10 tools, schemas, shell classifier, confirm+backup+audit, Blender
│   ├── storage.py           # %APPDATA% paths, atomic config, SQLite, async GGUF import, logs, crash reports
│   └── logger.py            # logging convenience re-exports
├── ui/
│   ├── theme.py             # dark glass theme, amber #E8A33D / leaf #7FB069, icons
│   ├── overlay.py           # 64px orb, command bubble, sticky notes, models panel, toasts, confirm popup
│   ├── workers.py           # FunctionWorker + SignalRelay (all blocking work off the GUI thread)
│   ├── main_window.py       # frameless shell, sidebar, status bar, Ctrl+K palette, confirmation bridge
│   ├── onboarding.py        # 3-step first-run wizard (nvidia-smi → models → say hello)
│   └── pages/               # Home, Models, Notes, History, Skills, Settings
├── tests/                   # 64 tests (CI: ubuntu + windows, headless Qt)
├── docs/
│   ├── V0.2_AUDIT.md
│   └── WINDOWS_VERIFICATION.md   # on-device checklist for the LOQ/RTX 3050
├── ARCHITECTURE.md
└── models/                  # *.gguf live here (gitignored — never commit)
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for design notes and
[docs/WINDOWS_VERIFICATION.md](docs/WINDOWS_VERIFICATION.md) for the
on-device test checklist (DPI clicking, Esc-stop, Blender, OOM fallback…).

---

## Development

```powershell
pip install -r requirements-dev.txt
pytest            # 64 tests, headless (QT_QPA_PLATFORM=offscreen is set by conftest)
ruff check .      # correctness lint (E9/F)
```

Build a distributable exe (onedir, ~models not included):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build.ps1
# -> dist\WaterFlow\WaterFlow.exe
```

> The sandbox that produced v0.2 has no Windows desktop, CUDA GPU, or real
> models, so on-device verification on the LOQ is still required — the
> checklist in `docs/WINDOWS_VERIFICATION.md` covers it item by item.

## Troubleshooting

- **Orb shows a black box** → update to v0.2 (transparent clear + click-through
  mask fixed this); check that no other always-on-top tool window is forcing it opaque.
- **Clicks land in the wrong place at 125%/150% scaling** → Ember converts
  logical→physical pixels per-monitor; if it persists, note the scaling % and
  app in a bug report with the audit log (History → Audit log).
- **“Hotkey already registered” toast** → another app owns Ctrl+Alt+Space;
  change it in Settings → Hotkeys.
- **Model runs very slowly** → your llama-cpp wheel is CPU-only; redo the
  CUDA build step above and restart Ember.
- **OOM / load failed at 32 layers** → expected fallback: Ember retries at
  24 → 16 → 0 layers automatically; check the Models page last-error line.
- **Reset everything** → Settings → *Run first-run setup again*, or delete
  `%APPDATA%\WaterFlow` (keep a copy of `config.json` first if you tuned settings).
