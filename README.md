# Water Flow 🍁

Local, typed AI assistant (**Ember**) for Windows 10/11, built with Rust + Tauri v2 and embedded llama.cpp.
No model server, cloud inference or telemetry.

## Run
1. Download the `WaterFlow-windows-x64` artifact: GitHub → Actions → Build Windows → latest run. Unzip it.
   `-vulkan.exe` uses the GPU; `-cpu.exe` means the Vulkan build failed (see that run's log).
2. Start the exe once, then put the GGUF files in `%APPDATA%\WaterFlow\models\` and press **Rescan models**:
   - `Qwen2.5-7B-Instruct-Q4_K_M.gguf` (General)
   - `Qwen2.5-Coder-7B-Instruct-Q4_K_M.gguf` (Code)
   - `Phi-3.5-mini-instruct-Q4_K_M.gguf` (Backup)

**Ctrl+Alt+Space** brings the window forward. **Esc Esc** (window focused) stops a reply.
Switch with the menu, or `Ember, code mode` / `Ember, general mode` / `Ember, second opinion`.

## Troubleshooting
- Missing model: check the filename and that the download finished.
- Slow replies: confirm you run the Vulkan exe and watch GPU memory in Task Manager.
- Crash while loading: close other GPU apps and try the Backup model.
- Blank window: install the Microsoft Edge WebView2 Runtime.

## Not ported yet
Orb and tray, automatic routing and idle return, screen reading and tools, confirmations and audit,
notes, history, settings, onboarding, drag-and-drop import, VRAM meter. The Python version of much of this is in `legacy-python/`.

Local CUDA build: `scripts\build-windows-cuda.ps1`.
