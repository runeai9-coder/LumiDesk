# Windows verification checklist — Water Flow v0.2.0

Run this on the Lenovo LOQ (Ryzen 7, RTX 3050 6 GB, 16 GB RAM, Windows 10/11)
after installing v0.2. Everything was verified headless in CI; the items
below need the real desktop, GPU, and models. Check each box in order and
note failures with the audit log (History → Audit log) attached.

## 1 · Install & first boot

- [ ] `pip install -r requirements.txt` succeeds on Python 3.11 x64.
- [ ] CUDA wheel built: `$env:CMAKE_ARGS="-DGGML_CUDA=on"; pip install --force-reinstall llama-cpp-python==0.2.90` (CUDA toolkit + VS Build Tools present).
- [ ] `python main.py` starts; no traceback; log line in `%APPDATA%\WaterFlow\logs\waterflow.log`.
- [ ] First-run wizard appears; step 1 detects **RTX 3050 6 GB** via `nvidia-smi`.
- [ ] `%APPDATA%\WaterFlow\config.json` created (schema 2) — repo `config.json` untouched.

## 2 · Models

- [ ] Drop the three expected GGUFs into the models folder (Models → *Open models folder*); Rescan assigns Orchestrator/Coder/Backup automatically.
- [ ] Drag a `.gguf` onto the orb: import progress shows, file copied once; dragging the same file again → “already in models / duplicate” skip, **no `(1).gguf` created**.
- [ ] A renamed copy `… (1).gguf` is reported as duplicate (kept file shown), not double-loaded.
- [ ] Load Orchestrator from Models page: progress bar moves, badge → **▶ AWAKE**, Task Manager shows GPU memory ≈ model size.
- [ ] *Test speed* returns a tok/s figure (expect roughly 25–45 tok/s fully offloaded on the 3050 for 7B Q4).
- [ ] Load Coder while Orchestrator is awake: old host process exits **before** the new one loads (check PID change / no VRAM spike-doubling); badge swaps.
- [ ] Manual assignment: assign a spare GGUF to Backup via combo → persists after restart; delete the file → assignment text preserved, slot shows MISSING with warning.

## 3 · Agent behaviour

- [ ] `note to self: buy milk` from the orb creates the note with **no model loaded** (fast path) and appears in Notes page.
- [ ] “What's on my screen?” describes the focused window (UIA observer) — no screenshot bytes in the prompt.
- [ ] Coding task inside VS Code routes to **Coder**; status bar shows the reason; `Ember, general mode` in VS Code stays on **Orchestrator** (explicit override).
- [ ] `Ember, second opinion: …` routes to **Backup**.
- [ ] Start a long task → try starting another: busy message, nothing overlaps. Duplicate-model switch during the task queues and applies after.
- [ ] Coder idle-return: after a coding task, wait ~90s with no task running → Orchestrator loads back automatically; during a task it does **not** switch.

## 4 · Safety

- [ ] Ask Ember to `Remove-Item` a test folder → confirmation popup appears; **Deny** → nothing deleted, audit shows denied; **Approve** → runs, audit shows approved.
- [ ] Ask it to overwrite an existing file → popup warns + timestamped backup created in `%APPDATA%\WaterFlow\backups\`; Deny leaves bytes intact.
- [ ] Ask for `format C:` (or similar) → hard-denied even via Approve-only flow; audit shows `denied_hard_denylist`.
- [ ] Leave a confirmation popup unanswered past the timeout → safely denied (Settings timeout default 300s; temporarily set lower to test).
- [ ] Model replying with `requires_confirmation: false` (prompt it to) → call rejected by schema validation; audit shows the failure.

## 5 · Hotkey, orb, tray, stop

- [ ] **Ctrl+Alt+Space** toggles the command bubble from any app; focus lands in the bubble; typing + Enter runs the task.
- [ ] Set the same hotkey in another app first → Ember shows the “already registered” toast and keeps running (tray still works).
- [ ] Change hotkey in Settings (e.g. Ctrl+Alt+Enter) → works **without restart**; old combo stops working.
- [ ] Orb: single click opens bubble (slight delay after release is expected — double-click detection), double-click opens main window; right-click menu has Stop + Quit.
- [ ] Orb is a clean circle (no black box), semi-transparent around the leaf art, and does not steal keyboard focus while typing in another app.
- [ ] **Esc ×2** during a generation → stops within a couple of seconds, reply shows “Task stopped by user.”
- [ ] Tray → *Stop Ember* during Blender run → Blender process is terminated/marked stopped.
- [ ] Close main window (✕) → hides to tray, orb + hotkey keep working; tray → *Quit* exits fully (no zombie `pythonw`, model host process gone in Task Manager).

## 6 · DPI & clicking (critical)

At **125%**, **150%**, and **200%** display scaling, on the internal panel **and** an external monitor if available:

- [ ] Ask Ember to click a specific button (e.g. “click the Send button in Notepad… open Notepad first”) → cursor lands on the target at each scaling.
- [ ] Move the main window/orb between monitors with different scaling → no jump/teleport, clicks still accurate on the new monitor.

## 7 · Blender

- [ ] Install Blender (auto-detected) or set its path in Settings → Tools.
- [ ] “Write and run a Blender Python script that creates a cube and renders one frame” → temp script runs headless, Blender exits 0, output file reported, temp `.py` cleaned up.
- [ ] Point Blender path at a bogus file → clean error reply (no hang, no crash), audit shows failure.

## 8 · VRAM / OOM behaviour

- [ ] With `n_ctx 8192` (Settings) and the 7B loaded at 32 layers, force memory pressure (or just load) → if OOM occurs, Ember retries 24 → 16 → 0 and reports `active_gpu_layers` in the status pill; no crash.
- [ ] Task Manager GPU memory never shows two 7B models resident simultaneously during switches.

## 9 · Persistence & recovery

- [ ] Restart the app → config, notes, history, assignments intact; window geometry restored where it was closed.
- [ ] Corrupt `%APPDATA%\WaterFlow\config.json` (write garbage) → restart recovers defaults and saves a backup of the corrupt file in `backups\`.
- [ ] History page: sessions list with messages; Clear history/audit ask first and work.
- [ ] Long replies scroll; chat keeps last session in `%APPDATA%` SQLite (`waterflow.sqlite3` exists, WAL files OK).

## 10 · Packaging (optional)

- [ ] `powershell -ExecutionPolicy Bypass -File scripts\build.ps1` produces `dist\WaterFlow\WaterFlow.exe`; launch it from a different folder — AppData config still found, orb appears.
- [ ] Start-with-Windows setting adds/removes the `HKCU\...\Run\Water Flow` entry (check `regedit` or Task Manager → Startup apps).

---

If any item fails: capture (1) the exact prompt, (2) `%APPDATA%\WaterFlow\logs\waterflow.log` tail,
(3) the Audit log rows for that task (History → Audit log), and (4) display scaling % — that
combination is enough to reproduce every failure class v0.2 was built to prevent.
